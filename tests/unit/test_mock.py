"""Mock exam composition and scoring."""

import pytest

from ckad.exercises import load_exercises
from ckad.mock import (
    AREAS,
    DEFAULT_TASKS,
    PASS_MARK,
    Result,
    area_of,
    area_weights,
    compose,
    domain_weights,
    remaining,
)


class TestCompose:
    def test_draws_the_requested_number(self):
        assert len(compose(16, seed=1)) == 16

    def test_weights_sum_to_100(self):
        assert sum(t.weight for t in compose(16, seed=1)) == pytest.approx(100.0, abs=0.01)

    def test_weights_sum_to_100_for_any_size(self):
        for n in (5, 10, 20, 25):
            assert sum(t.weight for t in compose(n, seed=n)) == pytest.approx(100.0, abs=0.01)

    def test_heavier_domains_get_more_of_the_score(self):
        by_domain = {}
        for t in compose(20, seed=3):
            by_domain[t.exercise.domain] = by_domain.get(t.exercise.domain, 0) + t.weight
        weights = domain_weights(load_exercises())
        heaviest = max(weights, key=lambda d: weights[d])
        lightest = min(weights, key=lambda d: weights[d])
        assert by_domain[heaviest] > by_domain.get(lightest, 0)

    def test_area_share_matches_the_published_curriculum(self):
        tasks = compose(20, seed=5)
        share = {}
        for t in tasks:
            share[t.area] = share.get(t.area, 0) + t.weight
        weights = area_weights()
        total = sum(weights[a] for a in share)
        for area, earned in share.items():
            assert earned == pytest.approx(100.0 * weights[area] / total, abs=0.01)

    def test_every_curriculum_area_is_represented(self):
        assert {t.area for t in compose(16, seed=1)} == set(AREAS)

    def test_only_scoreable_exercises_appear(self):
        # an exam has to produce a score, so a task with nothing to inspect cannot be in it
        assert all(t.exercise.scoreable for t in compose(25, seed=2))

    def test_legacy_zero_weight_domains_can_still_appear(self):
        # helm, crd and kustomize carry no weight in the pre-2021 taxonomy the
        # corpus is tagged with, but the current curriculum examines all three
        areas = {t.area for t in compose(25, seed=4)}
        assert "deployment" in areas

    def test_seed_is_reproducible(self):
        assert [t.exercise.id for t in compose(12, seed=7)] == \
               [t.exercise.id for t in compose(12, seed=7)]

    def test_different_seeds_differ(self):
        assert [t.exercise.id for t in compose(12, seed=1)] != \
               [t.exercise.id for t in compose(12, seed=2)]

    def test_no_duplicate_tasks(self):
        ids = [t.exercise.id for t in compose(25, seed=8)]
        assert len(ids) == len(set(ids))

    def test_empty_pool(self):
        assert compose(10, exercises=[]) == []

    def test_default_size_is_exam_shaped(self):
        assert 10 <= DEFAULT_TASKS <= 20


class TestScoring:
    def _result(self, outcomes):
        """outcomes: True, False, or a float for partial credit."""
        tasks = compose(len(outcomes), seed=1)
        for t, outcome in zip(tasks, outcomes, strict=False):
            if isinstance(outcome, bool):
                t.passed = outcome
                t.credit = 1.0 if outcome else 0.0
            else:
                t.passed = False
                t.credit = outcome
        return Result(tasks=tasks, duration=7200, elapsed=3600)

    def test_all_passed_is_100(self):
        assert self._result([True] * 10).score == pytest.approx(100.0, abs=0.1)

    def test_none_passed_is_zero(self):
        assert self._result([False] * 10).score == 0

    def test_pass_mark(self):
        r = self._result([True] * 10)
        assert r.passed
        r2 = self._result([False] * 10)
        assert not r2.passed

    def test_unattempted_tasks_score_nothing(self):
        tasks = compose(4, seed=1)
        tasks[0].passed = True
        tasks[0].credit = 1.0
        r = Result(tasks=tasks, duration=7200, elapsed=100)
        assert r.attempted == 1
        assert r.score == pytest.approx(tasks[0].weight, abs=0.05)  # score rounds to 1dp

    def test_by_domain_totals(self):
        r = self._result([True, False] * 5)
        totals = r.by_domain()
        assert sum(v["available"] for v in totals.values()) == pytest.approx(100.0, abs=0.1)
        assert all(v["earned"] <= v["available"] + 0.01 for v in totals.values())

    def test_serializes(self):
        d = self._result([True, False]).to_dict()
        assert set(d) >= {"score", "passed", "pass_mark", "by_domain", "detail"}
        assert d["pass_mark"] == PASS_MARK

    def test_ran_out_of_time_is_reported(self):
        tasks = compose(3, seed=1)
        r = Result(tasks=tasks, duration=7200, elapsed=7200, ran_out_of_time=True)
        assert r.to_dict()["ran_out_of_time"] is True


class TestRemaining:
    def test_counts_down(self, monkeypatch):
        import time as _t
        monkeypatch.setattr(_t, "monotonic", lambda: 100.0)
        assert remaining(40.0, 120) == pytest.approx(60.0)

    def test_never_negative(self, monkeypatch):
        import time as _t
        monkeypatch.setattr(_t, "monotonic", lambda: 1000.0)
        assert remaining(0.0, 120) == 0.0


class TestTask:
    def test_serializes(self):
        t = compose(1, seed=1)[0]
        t.passed = True
        assert t.to_dict()["passed"] is True
        assert t.to_dict()["weight"] > 0


class TestExamClock:
    """Time the harness spends building fixtures is not the candidate's to pay."""

    def test_overhead_is_not_charged(self, monkeypatch):
        import time as _t
        monkeypatch.setattr(_t, "monotonic", lambda: 100.0)
        # 60s of wall clock, 40s of it spent building fixtures
        assert remaining(40.0, 120, overhead=40.0) == pytest.approx(100.0)

    def test_without_overhead_it_is_plain_wall_clock(self, monkeypatch):
        import time as _t
        monkeypatch.setattr(_t, "monotonic", lambda: 100.0)
        assert remaining(40.0, 120) == pytest.approx(60.0)

    def test_still_never_negative(self, monkeypatch):
        import time as _t
        monkeypatch.setattr(_t, "monotonic", lambda: 10_000.0)
        assert remaining(0.0, 120, overhead=5.0) == 0.0


class TestCurriculumAreas:
    """The corpus is tagged with the pre-2021 domains; the exam is not."""

    def test_area_weights_sum_to_100(self):
        assert sum(area_weights().values()) == 100

    def test_published_weights(self):
        # training.linuxfoundation.org, verified against the certification page
        assert area_weights() == {
            "design_build": 20,
            "deployment": 20,
            "observability_maintenance": 15,
            "environment_config_security": 25,
            "services_networking": 20,
        }

    def test_helm_counts_towards_deployment(self, make_exercise):
        assert area_of(make_exercise(domain="helm")) == "deployment"

    def test_kustomize_counts_towards_deployment(self, make_exercise):
        assert area_of(make_exercise(domain="kustomize")) == "deployment"

    def test_crd_counts_towards_environment(self, make_exercise):
        assert area_of(make_exercise(domain="crd")) == "environment_config_security"

    def test_volumes_count_towards_design(self, make_exercise):
        assert area_of(make_exercise(domain="state_persistence")) == "design_build"

    def test_pod_design_rollouts_count_as_deployment(self, make_exercise):
        ex = make_exercise(domain="pod_design", task="Update the nginx image and watch the rollout")
        assert area_of(ex) == "deployment"

    def test_pod_design_jobs_count_as_design(self, make_exercise):
        ex = make_exercise(domain="pod_design", task="Create a job that runs five times",
                           solution=("kubectl create job pi --image=perl",))
        assert area_of(ex) == "design_build"

    def test_every_exercise_maps_to_a_known_area(self):
        assert all(area_of(e) in AREAS for e in load_exercises())


class TestPartialCredit:
    """A task three-quarters right is worth three-quarters of its weight."""

    def _tasks(self, credits):
        tasks = compose(len(credits), seed=1)
        for t, c in zip(tasks, credits, strict=False):
            t.passed = c == 1.0
            t.credit = c
        return tasks

    def test_half_credit_scores_half(self):
        r = Result(tasks=self._tasks([0.5, 0.5]), duration=7200, elapsed=10)
        assert r.score == pytest.approx(50.0, abs=0.2)

    def test_strict_score_ignores_partial_work(self):
        r = Result(tasks=self._tasks([0.75, 1.0]), duration=7200, elapsed=10)
        assert r.strict_score < r.score

    def test_full_credit_matches_strict(self):
        r = Result(tasks=self._tasks([1.0, 1.0]), duration=7200, elapsed=10)
        assert r.score == r.strict_score

    def test_partial_credit_can_carry_a_pass(self):
        # three of four tasks mostly right beats an all-or-nothing fail
        r = Result(tasks=self._tasks([0.75, 0.75, 0.75, 0.0]), duration=7200, elapsed=10)
        assert r.strict_score == 0
        assert r.score > 50

    def test_by_domain_credits_partial_work(self):
        r = Result(tasks=self._tasks([0.5] * 5), duration=7200, elapsed=10)
        totals = r.by_domain()
        assert all(v["earned"] < v["available"] for v in totals.values())
        assert sum(v["earned"] for v in totals.values()) == pytest.approx(50.0, abs=0.5)

    def test_task_reports_earned_marks(self):
        t = self._tasks([0.5])[0]
        assert t.earned == pytest.approx(t.weight * 0.5)
        assert t.to_dict()["credit"] == 0.5
