"""Lint rules and the soundness classifier."""


import pytest

from ckad import validate as V
from ckad.harness import Harness


def rules(findings):
    return {f.rule for f in findings}


class TestLintRules:
    def test_missing_verify_is_an_error(self, make_exercise):
        f = V.lint_exercise(make_exercise(verify=()))
        assert V.E_NO_VERIFY in rules(f)
        assert any(x.level == "error" for x in f if x.rule == V.E_NO_VERIFY)

    def test_malformed_check_is_an_error(self, make_exercise):
        f = V.lint_exercise(make_exercise(verify=({"nope": 1},)))
        assert V.E_BAD_SPEC in rules(f)

    def test_exit_code_only_list_check_warns(self, make_exercise):
        # a list exits 0 even when empty, so this can pass without the work
        f = V.lint_exercise(make_exercise(verify=("kubectl get deploy",)))
        assert V.W_WEAK_CHECK in rules(f)

    def test_exit_code_only_check_on_a_named_resource_is_fine(self, make_exercise):
        # `kubectl get deploy web` exits non-zero when web is missing
        f = V.lint_exercise(make_exercise(verify=("kubectl get deploy web",)))
        assert V.W_WEAK_CHECK not in rules(f)

    def test_query_check_does_not_warn(self, make_exercise):
        f = V.lint_exercise(make_exercise(verify=("kubectl get deploy web -o name",)))
        assert V.W_WEAK_CHECK not in rules(f)

    def test_expectation_check_does_not_warn(self, make_exercise):
        f = V.lint_exercise(make_exercise(
            verify=({"cmd": "kubectl get deploy web", "contains": "web"},)))
        assert V.W_WEAK_CHECK not in rules(f)

    def test_hardcoded_namespace_warns(self, make_exercise):
        f = V.lint_exercise(make_exercise(verify=("kubectl get po -n mynamespace -o name",)))
        assert V.W_HARDCODED_NS in rules(f)

    def test_long_namespace_flag_warns(self, make_exercise):
        f = V.lint_exercise(make_exercise(verify=("kubectl get po --namespace foo -o name",)))
        assert V.W_HARDCODED_NS in rules(f)

    def test_missing_solution_warns(self, make_exercise):
        assert V.W_NO_SOLUTION in rules(V.lint_exercise(make_exercise(solution=())))

    def test_interactive_solution_warns(self, make_exercise):
        f = V.lint_exercise(make_exercise(solution=("vim pod.yaml",)))
        assert V.W_INTERACTIVE in rules(f)

    def test_protected_cleanup_is_an_error(self, make_exercise):
        f = V.lint_exercise(make_exercise(cleanup=("kubectl delete ns kube-system",)))
        finding = next(x for x in f if x.rule == V.E_PROTECTED_CLEANUP)
        assert finding.level == "error"

    def test_missing_cleanup_warns(self, make_exercise):
        assert V.W_NO_CLEANUP in rules(V.lint_exercise(make_exercise(cleanup=())))

    def test_node_specific_exercise_warns(self, make_exercise):
        f = V.lint_exercise(make_exercise(task="ssh to node01 and check kubelet"))
        assert V.W_NODE_SPECIFIC in rules(f)

    def test_clean_exercise_has_no_findings(self, make_exercise):
        ex = make_exercise(
            verify=({"cmd": "kubectl get deploy web -o name", "contains": "web"},),
            solution=("kubectl create deploy web --image=nginx",),
            cleanup=("kubectl delete deploy web --ignore-not-found",),
        )
        assert V.lint_exercise(ex) == []

    def test_duplicate_ids_are_an_error(self, make_exercise):
        f = V.lint([make_exercise(id="dup"), make_exercise(id="dup")])
        assert V.E_DUP_ID in rules(f)

    def test_findings_serialize(self, make_exercise):
        d = V.lint_exercise(make_exercise(verify=()))[0].to_dict()
        assert set(d) == {"rule", "level", "exercise", "message"}


class TestClassify:
    def test_solved_and_control_failed_is_sound(self):
        assert V.classify(True, False) == "sound"

    def test_passing_without_doing_the_work_is_vacuous(self):
        assert V.classify(True, True) == "vacuous"

    def test_failing_its_own_solution_is_broken(self):
        assert V.classify(False, False) == "broken"

    def test_inverted_checks_are_unsound(self):
        assert V.classify(False, True) == "unsound"

    def test_no_result_is_an_error(self):
        assert V.classify(None, None) == "error"

    def test_without_control_only_the_solution_matters(self):
        assert V.classify(True, None) == "sound"
        assert V.classify(False, None) == "broken"


class TestReplay:
    def test_dry_run_replay_is_sound_shaped(self, make_exercise):
        # dry run treats checks as satisfied, so noop also "passes" -> vacuous
        h = Harness("s1", dry_run=True)
        v = V.replay(make_exercise(), h, control=True)
        assert v.status == "vacuous"
        assert v.solution_passed and v.noop_passed

    def test_control_can_be_skipped(self, make_exercise):
        v = V.replay(make_exercise(), Harness("s1", dry_run=True), control=False)
        assert v.noop_passed is None
        assert v.status == "sound"

    def test_exceptions_are_captured_not_raised(self, make_exercise, monkeypatch):
        def boom(*a, **k):
            raise RuntimeError("kaboom")

        h = Harness("s1", dry_run=True)
        monkeypatch.setattr(h, "run_exercise", boom)
        v = V.replay(make_exercise(), h, control=False)
        assert v.status == "error" and "kaboom" in v.error

    def test_verdict_serializes(self, make_exercise):
        d = V.replay(make_exercise(), Harness("s1", dry_run=True), control=False).to_dict()
        assert d["exercise"] == "ex-00" and d["status"] == "sound"


class TestSummarize:
    def test_counts_by_status(self):
        verdicts = [
            V.Verdict("a", "d", "sound"), V.Verdict("b", "d", "sound"),
            V.Verdict("c", "d", "broken"), V.Verdict("d", "d", "vacuous"),
        ]
        s = V.summarize(verdicts)
        assert (s["total"], s["sound"], s["broken"], s["vacuous"]) == (4, 2, 1, 1)

    def test_includes_lint_counts(self, make_exercise):
        s = V.summarize([], V.lint_exercise(make_exercise(verify=())))
        assert s["lint"]["errors"] >= 1


class TestControlHarness:
    def test_does_not_retry(self, make_exercise):
        h = Harness("s1", context="kind-x", retry=True)
        assert V._control_harness(h).retry is False
        assert V._control_harness(h).context == "kind-x"

    def test_uses_its_own_namespace(self, make_exercise):
        # the control's teardown must not delete the namespace the solution run needs
        h = Harness("s1", context="kind-x")
        ex = make_exercise()
        assert V._control_harness(h).namespace(ex) != h.namespace(ex)

    def test_control_run_does_not_wait_for_timeouts(self, make_exercise, monkeypatch):
        seen = []

        class Recorder(Harness):
            def run_exercise(self, ex, solver, index=1, total=1):
                seen.append((solver.name, self.retry))
                from ckad.harness import Attempt
                return Attempt(ex.id, ex.domain, solver.name, passed=solver.name == "solution")

        V.replay(make_exercise(), Recorder("s1", dry_run=True), control=True)
        assert ("noop", False) in seen
        assert ("solution", True) in seen


class TestManualClassification:
    def test_a_human_only_solution_is_manual_not_broken(self, make_exercise, monkeypatch):
        ex = make_exercise(solution=("kubectl exec -it web -- /bin/sh",),
                           verify=({"cmd": "false", "timeout": 0},))

        class Failing(Harness):
            def run_exercise(self, exercise, solver, index=1, total=1):
                from ckad.harness import Attempt
                return Attempt(exercise.id, exercise.domain, solver.name, passed=False)

        v = V.replay(ex, Failing("s1", dry_run=True), control=True)
        assert v.status == "manual"
        assert "shell inside a container" in v.manual_reason

    def test_a_replayable_solution_that_fails_is_broken(self, make_exercise):
        ex = make_exercise(solution=("kubectl create deploy web --image=nginx",),
                           verify=({"cmd": "false", "timeout": 0},))

        class Failing(Harness):
            def run_exercise(self, exercise, solver, index=1, total=1):
                from ckad.harness import Attempt
                return Attempt(exercise.id, exercise.domain, solver.name, passed=False)

        v = V.replay(ex, Failing("s1", dry_run=True), control=True)
        assert v.status == "broken"
        assert v.manual_reason is None

    def test_lint_flags_non_replayable_solutions(self, make_exercise):
        f = V.lint_exercise(make_exercise(solution=("kubectl exec -it web -- /bin/sh",)))
        assert V.W_NOT_REPLAYABLE in {x.rule for x in f}

    def test_summary_counts_manual(self):
        s = V.summarize([V.Verdict("a", "d", "manual"), V.Verdict("b", "d", "sound")])
        assert s["manual"] == 1 and s["sound"] == 1


class TestMissingFileRule:
    def test_flags_a_file_the_exercise_never_creates(self, make_exercise):
        ex = make_exercise(solution=("kubectl create cm c --from-file=config.txt",))
        f = [x for x in V.lint_exercise(ex) if x.rule == V.W_MISSING_FILE]
        assert f and "config.txt" in f[0].message

    def test_accepts_a_file_the_solution_creates(self, make_exercise):
        ex = make_exercise(solution=(
            "kubectl run web --image=nginx --dry-run=client -o yaml > pod.yaml",
            "kubectl create -f pod.yaml",
        ))
        assert not [x for x in V.lint_exercise(ex) if x.rule == V.W_MISSING_FILE]

    def test_keyed_from_file_reports_the_path_not_the_key(self, make_exercise):
        ex = make_exercise(solution=("kubectl create cm c --from-file=special=config4.txt",))
        f = [x for x in V.lint_exercise(ex) if x.rule == V.W_MISSING_FILE]
        assert "config4.txt" in f[0].message and "special" not in f[0].message

    def test_checks_are_scanned_too(self, make_exercise):
        ex = make_exercise(solution=(), verify=("kubectl apply -f missing.yaml",))
        assert [x for x in V.lint_exercise(ex) if x.rule == V.W_MISSING_FILE]

    def test_stdin_dash_is_not_a_file(self, make_exercise):
        ex = make_exercise(solution=("kubectl create -f -",))
        assert not [x for x in V.lint_exercise(ex) if x.rule == V.W_MISSING_FILE]

    def test_env_file_form(self, make_exercise):
        ex = make_exercise(solution=("kubectl create cm c --from-env-file=config.env",))
        f = [x for x in V.lint_exercise(ex) if x.rule == V.W_MISSING_FILE]
        assert "config.env" in f[0].message


class TestSweepTimeouts:
    def test_replay_all_caps_checks_by_default(self):
        assert V.DEFAULT_CHECK_TIMEOUT <= 30

    def test_control_harness_inherits_the_cap(self):
        h = Harness("s1", context="kind-x", max_check_timeout=7)
        assert V._control_harness(h).max_check_timeout == 7


class TestUnscoreableExercises:
    """Some tasks only read. No later inspection can tell whether they were done."""

    def test_unscoreable_exercise_is_not_replayed(self, make_exercise):
        ex = make_exercise(scoreable=False)
        v = V.replay(ex, Harness("s1", dry_run=True), control=True)
        assert v.status == "unscoreable"
        assert v.solution_passed is None

    def test_unscoreable_is_counted_separately(self, make_exercise):
        s = V.summarize([V.Verdict("a", "d", "unscoreable"), V.Verdict("b", "d", "sound")])
        assert s["unscoreable"] == 1
        assert s["sound"] == 1

    def test_unscoreable_needs_no_verify_block(self, make_exercise):
        ex = make_exercise(scoreable=False, verify=())
        assert V.lint_exercise(ex) == []

    def test_scoreable_exercise_still_needs_a_verify_block(self, make_exercise):
        f = V.lint_exercise(make_exercise(verify=()))
        assert V.E_NO_VERIFY in {x.rule for x in f}


class TestMissingFileRulePrecision:
    def test_test_dash_f_is_not_a_manifest_reference(self, make_exercise):
        ex = make_exercise(solution=("helm create chart",), verify=("test -f chart/Chart.yaml",))
        assert not [x for x in V.lint_exercise(ex) if x.rule == V.W_MISSING_FILE]

    def test_kubectl_dash_f_still_counts(self, make_exercise):
        ex = make_exercise(solution=("kubectl apply -f missing.yaml",))
        assert [x for x in V.lint_exercise(ex) if x.rule == V.W_MISSING_FILE]


class TestHardcodedNamespacePrecision:
    def test_namespace_the_exercise_creates_is_allowed(self, make_exercise):
        ex = make_exercise(solution=("kubectl create ns mynamespace",),
                           verify=("kubectl get po web -n mynamespace -o name",))
        assert not [x for x in V.lint_exercise(ex) if x.rule == V.W_HARDCODED_NS]

    def test_namespace_created_in_setup_is_allowed(self, make_exercise):
        ex = make_exercise(setup=("kubectl create ns one",),
                           verify=("kubectl get quota -n one -o name",))
        assert not [x for x in V.lint_exercise(ex) if x.rule == V.W_HARDCODED_NS]

    def test_foreign_namespace_still_warns(self, make_exercise):
        ex = make_exercise(verify=("kubectl get po -n kube-system -o name",))
        assert [x for x in V.lint_exercise(ex) if x.rule == V.W_HARDCODED_NS]


class TestHealthy:
    def _s(self, **kw):
        base = dict(total=4, sound=4, broken=0, vacuous=0, manual=0, unscoreable=0, unsound=0, errored=0)
        return {**base, **kw}

    def test_declared_statuses_are_not_failures(self):
        # an unscoreable or manual exercise is labelled on purpose; CI must not fail on it
        assert V.healthy(self._s(sound=2, unscoreable=1, manual=1))

    @pytest.mark.parametrize("bad", ["broken", "vacuous", "unsound", "errored"])
    def test_defects_fail(self, bad):
        assert not V.healthy(self._s(sound=3, **{bad: 1}))
