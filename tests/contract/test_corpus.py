"""Contract tests over the real exercise corpus.

Structural invariants are hard assertions. Known quality debt (checks that only
assert an exit code, solutions needing a human) is held under a ratchet: the
counts may fall, never rise.
"""

from __future__ import annotations

import re

import pytest
import yaml

from ckad import validate as V
from ckad.checks import SpecError
from ckad.exercises import EXERCISES_DIR, Exercise, get_domains, load_exercises
from ckad.harness import guards_protected_namespace
from ckad.session import namespace_for

ALL = load_exercises()
IDS = [e.id for e in ALL]

# Ratchets: current known debt. Lower these as the corpus improves; never raise.
MAX_WEAK_CHECKS = 0
MAX_INTERACTIVE_SOLUTIONS = 0
MAX_HARDCODED_NAMESPACES = 0
MAX_NOT_REPLAYABLE = 0
MAX_MISSING_FILES = 0


@pytest.mark.parametrize("ex", ALL, ids=IDS)
class TestEveryExercise:
    def test_has_an_id_matching_its_domain(self, ex):
        assert ex.id.startswith(ex.domain)

    def test_has_a_task(self, ex):
        assert ex.task.strip()

    def test_weight_is_a_percentage(self, ex):
        assert 0 <= ex.weight <= 100

    def test_checks_parse(self, ex):
        try:
            assert len(ex.checks) == len(ex.verify)
        except SpecError as e:
            pytest.fail(f"{ex.id}: {e}")

    def test_is_scoreable(self, ex):
        assert ex.verify, f"{ex.id} has no verify block, so it can never be scored"

    def test_cleanup_spares_protected_namespaces(self, ex):
        offenders = [c for c in ex.cleanup if guards_protected_namespace(c)]
        assert not offenders, f"{ex.id} would delete a protected namespace: {offenders}"

    def test_solution_never_deletes_protected_namespaces(self, ex):
        offenders = [c for c in ex.solution if guards_protected_namespace(c)]
        assert not offenders, f"{ex.id} solution targets a protected namespace: {offenders}"

    def test_produces_a_valid_namespace(self, ex):
        ns = namespace_for("20250101-120000", ex.id)
        assert 0 < len(ns) <= 63
        assert ns[0].isalnum() and ns[-1].isalnum()

    def test_no_lint_errors(self, ex):
        errors = [f for f in V.lint_exercise(ex) if f.level == "error"]
        assert not errors, "; ".join(str(e) for e in errors)

    def test_fixed_namespace_is_isolated(self, ex):
        namespaces = _created_namespaces(ex.setup + ex.solution)
        if not namespaces:
            return
        for ns in namespaces:
            delete_re = re.compile(rf"\bdelete\s+(?:ns|namespace)\s+{re.escape(ns)}\b")
            leading_deletes = []
            for step in ex.setup:
                if re.search(r"\bdelete\s+(?:ns|namespace)\b", step):
                    leading_deletes.append(step)
                else:
                    break
            assert any(delete_re.search(s) for s in leading_deletes), (
                f"{ex.id} creates namespace {ns!r} without deleting it first in setup"
            )
            assert any(delete_re.search(s) for s in ex.cleanup), (
                f"{ex.id} creates namespace {ns!r} without deleting it in cleanup"
            )

    def test_files_the_checks_read_are_named(self, ex):
        # a check that reads pod.yaml is unanswerable if the task never says pod.yaml
        if not ex.scoreable:
            return
        setup = " ".join(map(str, ex.setup))
        for c in ex.checks:
            for f in re.findall(r"(?<![\w/.-])([\w.-]+\.(?:ya?ml|txt|json|sh|log|out|tgz|tar))\b", c.cmd):
                assert f in ex.task or f in setup, f"{ex.id}: checks read {f}, task never names it"

    def test_has_a_quick_reference_on_allowed_sites(self, ex):
        # the exam shows allowed docs per task; only these sites are allowed
        allowed = ("https://kubernetes.io/docs/", "https://kubernetes.io/blog/", "https://helm.sh/docs/")
        assert ex.docs, f"{ex.id}: no Quick Reference in src/ckad/docs.yaml"
        assert all(u.startswith(allowed) for u in ex.docs), f"{ex.id}: {ex.docs}"


def _created_namespaces(cmds: tuple[str, ...]) -> list[str]:
    seen: list[str] = []
    for cmd in cmds:
        for name in re.findall(r"\bcreate\s+(?:ns|namespace)\s+([a-z0-9][-a-z0-9]*)", cmd):
            if name not in seen:
                seen.append(name)
        if re.search(r"\bkind:\s*Namespace\b", cmd):
            for doc in cmd.split("---"):
                if re.search(r"\bkind:\s*Namespace\b", doc):
                    m = re.search(
                        r"\bmetadata:\s*\n(?:\s+[^\n]*\n)*?\s+name:\s*([a-z0-9][-a-z0-9]*)",
                        doc,
                    )
                    if m and m.group(1) not in seen:
                        seen.append(m.group(1))
    return seen


class TestCorpusShape:
    def test_ids_are_unique(self):
        assert len(IDS) == len(set(IDS))

    def test_every_domain_file_has_exercises(self):
        for domain in get_domains():
            assert [e for e in ALL if e.domain == domain], f"{domain}.yaml is empty"

    def test_graded_weights_sum_to_100(self):
        weights = {e.domain: e.weight for e in ALL}
        assert sum(weights.values()) == 100

    def test_weight_is_consistent_within_a_domain(self):
        seen: dict[str, int] = {}
        for e in ALL:
            assert seen.setdefault(e.domain, e.weight) == e.weight, \
                f"{e.domain} has mixed weights"

    def test_domain_name_is_consistent_within_a_domain(self):
        seen: dict[str, str] = {}
        for e in ALL:
            assert seen.setdefault(e.domain, e.domain_name) == e.domain_name

    def test_index_matches_the_corpus(self):
        with open(EXERCISES_DIR / "index.yaml") as f:
            index = yaml.safe_load(f) or []
        indexed = {row["id"] for row in index}
        missing = indexed - set(IDS)
        assert not missing, f"index.yaml lists exercises that no longer exist: {sorted(missing)}"

    def test_every_yaml_file_parses(self):
        for path in EXERCISES_DIR.glob("*.yaml"):
            with open(path) as f:
                assert yaml.safe_load(f) is not None, f"{path.name} is empty or invalid"

    def test_every_entry_becomes_an_exercise(self):
        for path in EXERCISES_DIR.glob("*.yaml"):
            if path.name == "index.yaml":
                continue
            with open(path) as f:
                for row in yaml.safe_load(f) or []:
                    Exercise.from_dict(row)


class TestQualityRatchets:
    """These may only improve. If one fails low, lower the ratchet."""

    def test_exit_code_only_checks_do_not_increase(self):
        weak = [f for f in V.lint(ALL) if f.rule == V.W_WEAK_CHECK]
        assert len(weak) <= MAX_WEAK_CHECKS, (
            f"{len(weak)} exit-code-only checks (limit {MAX_WEAK_CHECKS}). "
            "Give the new check an expectation (equals/contains/-o name)."
        )

    def test_interactive_solutions_do_not_increase(self):
        found = [f for f in V.lint(ALL) if f.rule == V.W_INTERACTIVE]
        assert len(found) <= MAX_INTERACTIVE_SOLUTIONS

    def test_hardcoded_namespaces_do_not_increase(self):
        found = [f for f in V.lint(ALL) if f.rule == V.W_HARDCODED_NS]
        assert len(found) <= MAX_HARDCODED_NAMESPACES

    def test_non_replayable_solutions_do_not_increase(self):
        found = [f for f in V.lint(ALL) if f.rule == V.W_NOT_REPLAYABLE]
        assert len(found) <= MAX_NOT_REPLAYABLE, (
            f"{len(found)} solutions cannot be replayed (limit {MAX_NOT_REPLAYABLE})"
        )

    def test_missing_file_references_do_not_increase(self):
        found = [f for f in V.lint(ALL) if f.rule == V.W_MISSING_FILE]
        assert len(found) <= MAX_MISSING_FILES, (
            f"{len(found)} exercises read a local file nothing creates (limit {MAX_MISSING_FILES})"
        )

    def test_no_errors_anywhere(self):
        errors = [f for f in V.lint(ALL) if f.level == "error"]
        assert not errors, "\n".join(str(e) for e in errors)

    def test_ratchets_are_not_slack(self):
        """Keep the ratchets honest: they must track the real counts, not sit far above."""
        findings = V.lint(ALL)
        for rule, limit in ((V.W_WEAK_CHECK, MAX_WEAK_CHECKS),
                            (V.W_INTERACTIVE, MAX_INTERACTIVE_SOLUTIONS),
                            (V.W_HARDCODED_NS, MAX_HARDCODED_NAMESPACES),
                            (V.W_NOT_REPLAYABLE, MAX_NOT_REPLAYABLE),
                            (V.W_MISSING_FILE, MAX_MISSING_FILES)):
            actual = len([f for f in findings if f.rule == rule])
            assert limit - actual <= 5, (
                f"ratchet for {rule} is {limit} but only {actual} remain -- lower it"
            )
