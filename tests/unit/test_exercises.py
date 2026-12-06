"""Corpus loading, domain resolution, and weighted selection."""

import pytest

from ckad.checks import SpecError
from ckad.exercises import (
    Action,
    Exercise,
    by_id,
    domain_weights,
    get_domains,
    load_exercises,
    resolve_domain,
    select,
)


class TestAction:
    @pytest.mark.parametrize("raw,expected", [
        ("", Action.ENTER), ("enter", Action.ENTER),
        ("s", Action.SOLUTION), ("solution", Action.SOLUTION),
        ("n", Action.SKIP), ("skip", Action.SKIP),
        ("h", Action.HINT), ("hint", Action.HINT),
        ("q", Action.QUIT), ("quit", Action.QUIT),
    ])
    def test_parsing(self, raw, expected):
        assert Action.from_str(raw) is expected

    def test_case_and_whitespace_insensitive(self):
        assert Action.from_str("  Q  ") is Action.QUIT

    @pytest.mark.parametrize("raw", ["bogus", "x", "sol", "qui"])
    def test_rejects_unknown(self, raw):
        with pytest.raises(ValueError, match="unknown action"):
            Action.from_str(raw)


class TestExerciseDataclass:
    def test_from_dict(self):
        ex = Exercise.from_dict({
            "id": "t-00", "domain": "core_concepts", "domain_name": "Core Concepts",
            "weight": 13, "title": "T", "task": "Do it", "hints": ["h"],
            "solution": ["kubectl run x"], "verify": ["kubectl get po x -o name"],
            "cleanup": ["kubectl delete po x"],
        })
        assert ex.id == "t-00"
        assert ex.hints == ("h",)

    def test_task_defaults_to_title(self):
        ex = Exercise.from_dict({"id": "x", "domain": "d", "domain_name": "D", "title": "T"})
        assert ex.task == "T"

    def test_missing_required_key_raises(self):
        with pytest.raises(SpecError, match="missing keys"):
            Exercise.from_dict({"id": "x", "domain": "d"})

    def test_null_lists_become_empty_tuples(self):
        ex = Exercise.from_dict({"id": "x", "domain": "d", "domain_name": "D",
                                 "title": "T", "hints": None, "verify": None})
        assert ex.hints == () and ex.verify == ()

    def test_frozen(self):
        ex = Exercise.from_dict({"id": "x", "domain": "d", "domain_name": "D", "title": "T"})
        with pytest.raises(AttributeError):
            ex.id = "y"

    def test_mapping_checks_survive_freezing(self):
        ex = Exercise.from_dict({
            "id": "x", "domain": "d", "domain_name": "D", "title": "T",
            "verify": [{"cmd": "kubectl get po", "equals": "Running"}],
        })
        assert ex.checks[0].equals == "Running"
        hash(ex)  # still hashable, i.e. genuinely frozen

    def test_public_view_hides_the_solution(self):
        ex = Exercise.from_dict({"id": "x", "domain": "d", "domain_name": "D", "title": "T",
                                 "solution": ["kubectl run x"], "verify": ["a", "b"]})
        pub = ex.public()
        assert "solution" not in pub
        assert pub["check_count"] == 2


class TestLoading:
    def test_loads_the_whole_corpus(self):
        exercises = load_exercises()
        assert len(exercises) > 50
        assert all(isinstance(e, Exercise) for e in exercises)

    def test_every_exercise_has_a_unique_id(self):
        ids = [e.id for e in load_exercises()]
        assert len(ids) == len(set(ids))

    def test_index_yaml_is_not_loaded_as_exercises(self):
        assert all(e.domain != "index" for e in load_exercises())

    def test_filter_by_domain(self):
        exercises = load_exercises(domain="core_concepts")
        assert exercises and {e.domain for e in exercises} == {"core_concepts"}

    def test_filter_by_ids(self):
        first = load_exercises()[0]
        assert [e.id for e in load_exercises(ids=[first.id])] == [first.id]

    def test_by_id_lookup(self):
        catalog = by_id()
        assert catalog[next(iter(catalog))].id in catalog

    def test_domains_match_yaml_files(self):
        assert set(get_domains()) == {e.domain for e in load_exercises()}

    def test_domain_weights_are_percentages(self):
        weights = domain_weights()
        assert all(0 <= w <= 100 for w in weights.values())

    def test_exam_weights_sum_to_100(self):
        # crd and helm are 0-weight bonus domains; the graded domains must total 100
        assert sum(domain_weights().values()) == 100


class TestResolveDomain:
    def test_none_passes_through(self):
        assert resolve_domain(None) is None

    def test_exact_name(self):
        assert resolve_domain("configuration") == "configuration"

    def test_unique_prefix(self):
        assert resolve_domain("config") == "configuration"

    def test_unknown_raises(self):
        with pytest.raises(ValueError, match="unknown domain"):
            resolve_domain("nonsense")

    def test_ambiguous_prefix_raises(self, monkeypatch):
        monkeypatch.setattr("ckad.exercises.get_domains", lambda: ["core_a", "core_b"])
        with pytest.raises(ValueError, match="ambiguous"):
            resolve_domain("core")


class TestSelect:
    def test_returns_requested_count(self):
        assert len(select(load_exercises(), count=7, seed=1)) == 7

    def test_count_above_corpus_returns_everything(self):
        exercises = load_exercises(domain="crd")
        assert len(select(exercises, count=999)) == len(exercises)

    def test_seed_is_reproducible(self):
        exercises = load_exercises()
        a = [e.id for e in select(exercises, count=10, seed=42)]
        b = [e.id for e in select(exercises, count=10, seed=42)]
        assert a == b

    def test_different_seeds_differ(self):
        exercises = load_exercises()
        a = [e.id for e in select(exercises, count=10, seed=1)]
        b = [e.id for e in select(exercises, count=10, seed=2)]
        assert a != b

    def test_selection_has_no_duplicates(self):
        ids = [e.id for e in select(load_exercises(), count=20, seed=3)]
        assert len(ids) == len(set(ids))

    def test_does_not_disturb_global_random_state(self):
        import random
        random.seed(99)
        expected = random.random()
        random.seed(99)
        select(load_exercises(), count=5, seed=1)
        assert random.random() == expected

    def test_spreads_across_domains(self):
        picked = select(load_exercises(), count=12, seed=7)
        assert len({e.domain for e in picked}) >= 4

    def test_heavier_domains_appear_more_often(self):
        # over many draws, a 20%-weight domain should out-appear a 2% one
        tally = {}
        for seed in range(40):
            for e in select(load_exercises(), count=10, seed=seed):
                tally[e.domain] = tally.get(e.domain, 0) + 1
        weights = domain_weights()
        heaviest = max(weights, key=lambda d: weights[d])
        lightest = min(weights, key=lambda d: weights[d])
        assert tally.get(heaviest, 0) > tally.get(lightest, 0)

    def test_empty_input(self):
        assert select([], count=5) == []
