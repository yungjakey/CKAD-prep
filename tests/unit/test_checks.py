"""Check parsing and evaluation -- the part that decides pass/fail."""

import time

import pytest

from ckad.checks import (
    Check,
    CheckResult,
    SpecError,
    is_query,
    partial_score,
    run_check,
    run_checks,
)


class TestParsing:
    def test_bare_string_asserts_exit_code(self):
        c = Check.from_spec("kubectl get deploy web")
        assert c.rc == 0
        assert c.not_empty is False

    def test_output_query_also_asserts_non_empty(self):
        # `kubectl get po -o name` exits 0 with no output when nothing matches
        c = Check.from_spec("kubectl get po -l app=web -o name")
        assert c.not_empty is True

    @pytest.mark.parametrize("cmd", [
        "kubectl get po -o name",
        "kubectl get po -o jsonpath='{.items[0]}'",
        "kubectl get po -o go-template='{{.x}}'",
        "kubectl get po -o custom-columns=NAME:.metadata.name",
        "kubectl get po --no-headers",
    ])
    def test_query_forms_detected(self, cmd):
        assert is_query(cmd)

    def test_plain_get_is_not_a_query(self):
        assert not is_query("kubectl get po")

    def test_echo_is_manual(self):
        c = Check.from_spec("echo check this yourself")
        assert c.manual is True
        assert c.rc is None

    def test_mapping_spec(self):
        c = Check.from_spec({"cmd": "kubectl get po x -o jsonpath={.status.phase}",
                             "equals": "Running", "timeout": 5})
        assert c.equals == "Running"
        assert c.timeout == 5
        assert c.rc == 0

    def test_mapping_rejects_unknown_keys(self):
        with pytest.raises(SpecError, match="unknown check keys"):
            Check.from_spec({"cmd": "kubectl get po", "equalz": "Running"})

    def test_mapping_requires_cmd(self):
        with pytest.raises(SpecError, match="requires 'cmd'"):
            Check.from_spec({"equals": "Running"})

    def test_empty_string_rejected(self):
        with pytest.raises(SpecError):
            Check.from_spec("   ")

    def test_wrong_type_rejected(self):
        with pytest.raises(SpecError):
            Check.from_spec(["kubectl", "get"])


class TestWeakness:
    def test_exit_code_only_check_is_weak(self):
        assert Check.from_spec("kubectl get po").is_weak

    def test_query_check_is_not_weak(self):
        assert not Check.from_spec("kubectl get po -o name").is_weak

    def test_expectation_makes_it_strong(self):
        assert not Check.from_spec({"cmd": "kubectl get po", "contains": "web"}).is_weak

    def test_manual_check_is_not_weak(self):
        assert not Check.from_spec("echo verify by hand").is_weak


class TestEvaluate:
    def test_rc_mismatch(self):
        assert "rc=1" in Check.from_spec("kubectl get po").evaluate("", 1)

    def test_rc_match(self):
        assert Check.from_spec("kubectl get po").evaluate("anything", 0) is None

    def test_not_empty_catches_vacuous_pass(self):
        c = Check.from_spec("kubectl get po -o name")
        assert c.evaluate("", 0) == "stdout empty (want non-empty)"
        assert c.evaluate("pod/web", 0) is None

    def test_equals_is_whitespace_tolerant(self):
        c = Check.from_spec({"cmd": "x", "equals": "Running"})
        assert c.evaluate("Running\n", 0) is None
        assert c.evaluate("Pending", 0) is not None

    def test_contains(self):
        c = Check.from_spec({"cmd": "x", "contains": "web"})
        assert c.evaluate("deployment.apps/web", 0) is None
        assert c.evaluate("deployment.apps/api", 0) is not None

    def test_not_contains(self):
        c = Check.from_spec({"cmd": "x", "not_contains": "Error"})
        assert c.evaluate("Running", 0) is None
        assert c.evaluate("CreateContainerError", 0) is not None

    def test_matches_regex(self):
        c = Check.from_spec({"cmd": "x", "matches": r"^\d+/\d+$"})
        assert c.evaluate("3/3", 0) is None
        assert c.evaluate("three", 0) is not None

    def test_empty_expectation(self):
        c = Check.from_spec({"cmd": "x", "empty": True})
        assert c.evaluate("", 0) is None
        assert c.evaluate("pod/web", 0) is not None

    def test_count(self):
        c = Check.from_spec({"cmd": "x", "count": 3})
        assert c.evaluate("a\nb\nc", 0) is None
        assert c.evaluate("a\nb", 0) == "2 line(s), want 3"

    def test_count_ignores_blank_lines(self):
        assert Check.from_spec({"cmd": "x", "count": 2}).evaluate("a\n\nb\n", 0) is None

    def test_min_count(self):
        c = Check.from_spec({"cmd": "x", "min_count": 2})
        assert c.evaluate("a\nb\nc", 0) is None
        assert c.evaluate("a", 0) is not None

    def test_rc_checked_before_content(self):
        c = Check.from_spec({"cmd": "x", "equals": "Running"})
        assert "rc=" in c.evaluate("Running", 1)


class TestRunCheck:
    def test_pass(self, fake_shell):
        fake_shell.default = ("pod/web", "", 0)
        r = run_check(Check.from_spec("kubectl get po -o name"), fake_shell)
        assert r.status == "pass" and r.ok

    def test_fail_reports_reason(self, fake_shell):
        fake_shell.default = ("", "not found", 1)
        c = Check.from_spec({"cmd": "kubectl get po web", "timeout": 0})
        r = run_check(c, fake_shell)
        assert r.status == "fail"
        assert "rc=1" in r.reason
        assert not r.ok

    def test_not_found_gives_up_after_a_short_grace(self, fake_shell, monkeypatch):
        # the candidate submitted and the object is not there: do not burn the full window
        import ckad.checks as C
        monkeypatch.setattr(C, "NOT_FOUND_GRACE", 0.2)
        fake_shell.default = ("", 'Error from server (NotFound): pods "consumer" not found', 1)
        c = Check.from_spec({"cmd": "kubectl get po consumer -o name", "timeout": 30, "interval": 0.05})
        t0 = time.monotonic()
        assert run_check(c, fake_shell).status == "fail"
        assert time.monotonic() - t0 < 2

    def test_manual_is_not_executed(self, fake_shell):
        r = run_check(Check.from_spec("echo do it yourself"), fake_shell)
        assert r.status == "manual" and r.ok
        assert fake_shell.calls == []

    def test_dry_run_is_not_executed(self, fake_shell):
        r = run_check(Check.from_spec("kubectl get po"), fake_shell, dry_run=True)
        assert r.status == "dry-run" and r.ok
        assert fake_shell.calls == []

    def test_retries_until_ready(self, fake_shell):
        # pod is Pending, then Running -- the check must wait rather than fail
        fake_shell.sequence = [("Pending", "", 0), ("Running", "", 0)]
        c = Check.from_spec({"cmd": "kubectl get po web -o jsonpath={.status.phase}",
                             "equals": "Running", "timeout": 5, "interval": 0.01})
        r = run_check(c, fake_shell)
        assert r.status == "pass"
        assert r.attempts == 2

    def test_no_retry_fails_fast(self, fake_shell):
        fake_shell.default = ("Pending", "", 0)
        c = Check.from_spec({"cmd": "x", "equals": "Running", "timeout": 5})
        r = run_check(c, fake_shell, retry=False)
        assert r.status == "fail"
        assert r.attempts == 1

    def test_result_serializes(self, fake_shell):
        fake_shell.default = ("pod/web", "", 0)
        d = run_check(Check.from_spec("kubectl get po -o name"), fake_shell).to_dict()
        assert d["status"] == "pass"
        assert d["expect"] == ["rc==0", "stdout non-empty"]


class TestRunChecks:
    def test_all_pass(self, fake_shell):
        fake_shell.default = ("out", "", 0)
        ok, results = run_checks([Check.from_spec("a"), Check.from_spec("b")], fake_shell)
        assert ok and len(results) == 2

    def test_one_failure_fails_the_set(self, fake_shell):
        fake_shell.sequence = [("out", "", 0), ("", "boom", 1)]
        checks = [Check.from_spec("a"), Check.from_spec({"cmd": "b", "timeout": 0})]
        ok, results = run_checks(checks, fake_shell)
        assert not ok
        assert [r.status for r in results] == ["pass", "fail"]

    def test_empty_set_passes_vacuously(self, fake_shell):
        ok, results = run_checks([], fake_shell)
        assert ok and results == []


class TestWeaknessIsKubectlSpecific:
    """`test -f x` fails when the file is missing: its exit code is the assertion."""

    @pytest.mark.parametrize("cmd", ["test -f chart/Chart.yaml", "grep -q nginx out.txt",
                                     "diff a.yaml b.yaml"])
    def test_shell_predicates_are_not_weak(self, cmd):
        assert not Check.from_spec(cmd).is_weak

    def test_kubectl_list_is_still_weak(self):
        assert Check.from_spec("kubectl get po").is_weak

    def test_helm_list_is_still_weak(self):
        assert Check.from_spec("helm list").is_weak


class TestPartialScore:
    """The exam marks per requirement, so a task can be partly right."""

    def _r(self, status, weight=1.0):
        return CheckResult(Check(cmd="x", weight=weight), status)

    def test_all_passed(self):
        assert partial_score([self._r("pass")] * 4) == 1.0

    def test_none_passed(self):
        assert partial_score([self._r("fail")] * 4) == 0.0

    def test_three_of_four(self):
        assert partial_score([self._r("pass")] * 3 + [self._r("fail")]) == 0.75

    def test_check_weights_are_respected(self):
        # a heavy requirement missed costs more than a light one
        results = [self._r("pass"), self._r("pass"), self._r("fail", 3.0)]
        assert partial_score(results) == pytest.approx(0.4)

    def test_manual_checks_carry_no_marks(self):
        # they were never executed, so they must neither inflate nor penalise
        results = [self._r("pass"), self._r("fail"), self._r("manual")]
        assert partial_score(results) == 0.5

    def test_only_manual_checks_scores_as_satisfied(self):
        assert partial_score([self._r("manual")]) == 1.0

    def test_dry_run_checks_carry_no_marks(self):
        assert partial_score([self._r("dry-run"), self._r("pass")]) == 1.0

    def test_no_results_at_all(self):
        assert partial_score([]) == 1.0

    def test_zero_total_weight(self):
        assert partial_score([self._r("fail", 0.0)]) == 0.0

    def test_checks_the_setup_already_met_earn_nothing(self):
        # pod_design-32: "rollout stays paused" holds before any work; doing nothing scored 15%
        results = [self._r("fail"), self._r("pass")]
        assert partial_score(results, baseline={1}) == 0.0

    def test_baseline_checks_still_have_to_hold(self):
        # breaking what was already true counts as a missed requirement
        results = [self._r("pass"), self._r("fail")]
        assert partial_score(results, baseline={1}) == 0.5

    def test_a_fully_passed_task_is_full_marks_whatever_the_baseline(self):
        results = [self._r("pass"), self._r("pass")]
        assert partial_score(results, baseline={0, 1}) == 1.0

    def test_baseline_plus_real_work(self):
        results = [self._r("pass"), self._r("pass"), self._r("pass")]
        assert partial_score(results, baseline={2}) == 1.0

    def test_weight_is_parseable_from_a_spec(self):
        assert Check.from_spec({"cmd": "x", "weight": 2.5}).weight == 2.5

    def test_weight_defaults_to_one(self):
        assert Check.from_spec("kubectl get po web").weight == 1.0
