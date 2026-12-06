"""Session state: naming, scoring, persistence, teardown accounting."""

import json

import pytest

from ckad import cluster
from ckad import session as sess


class TestHome:
    def test_respects_ckad_home(self, ckad_home):
        assert sess.sessions_dir() == ckad_home / "sessions"

    def test_falls_back_to_dot_ckad(self, monkeypatch, tmp_path):
        monkeypatch.delenv("CKAD_HOME", raising=False)
        monkeypatch.setattr(sess.Path, "home", staticmethod(lambda: tmp_path))
        assert sess.home() == tmp_path / ".ckad"


class TestNamespaceNaming:
    def test_prefix_is_session_scoped(self):
        # same day, same mode prefix: the old `sid[:8]` scheme gave all of these one prefix
        ids = ["20250101-120000", "20250101-130000", "agent-20250101-120000",
               "agent-20250102-120000", "validate-20250101-120000", "validate-20250102-120000"]
        prefixes = {sess.ns_prefix(i) for i in ids}
        assert len(prefixes) == len(ids)
        assert all(p.startswith("ckad-") and len(p) == 13 for p in prefixes)

    def test_new_ids_started_together_differ(self):
        assert sess.new_id("mock-") != sess.new_id("mock-")

    def test_namespace_is_unique_per_exercise(self):
        a = sess.namespace_for("20250101-120000", "core_concepts-00")
        b = sess.namespace_for("20250101-120000", "core_concepts-01")
        assert a != b

    def test_namespace_is_dns_safe(self):
        ns = sess.namespace_for("20250101-120000", "Weird_ID.with/chars")
        assert ns.islower()
        assert all(c.isalnum() or c == "-" for c in ns)
        assert not ns.startswith("-") and not ns.endswith("-")

    def test_namespace_respects_the_63_char_limit(self):
        ns = sess.namespace_for("20250101-120000", "x" * 200)
        assert len(ns) <= 63

    def test_namespace_is_deterministic(self):
        assert sess.namespace_for("s1", "e1") == sess.namespace_for("s1", "e1")

    def test_labels_identify_the_session(self):
        labels = sess.ns_labels("sid-1", "ex-1")
        assert labels["ckad-session"] == "sid-1"


class TestLifecycle:
    def test_create_writes_session_file(self):
        s = sess.create("s1", "core_concepts", ["a", "b"])
        assert sess.exists("s1")
        assert s["status"] == "active"
        assert s["version"] == sess.SCHEMA_VERSION
        assert [e["id"] for e in s["exercises"]] == ["a", "b"]

    def test_create_assigns_namespaces(self):
        s = sess.create("s1", None, ["a"])
        assert s["exercises"][0]["namespace"].startswith("ckad-")

    def test_load_missing_session_raises(self):
        with pytest.raises(FileNotFoundError, match="no such session"):
            sess.load("nope")

    def test_save_is_atomic(self, ckad_home):
        sess.create("s1", None, ["a"])
        s = sess.load("s1")
        sess.save(s)
        leftovers = list((ckad_home / "sessions" / "s1").glob("*.tmp"))
        assert leftovers == []

    def test_list_all_newest_first(self):
        sess.create("20250101-000000", None, ["a"])
        sess.create("20250102-000000", None, ["a"])
        assert [s["id"] for s in sess.list_all()][0] == "20250102-000000"

    def test_list_all_skips_corrupt_sessions(self, ckad_home):
        sess.create("good", None, ["a"])
        bad = ckad_home / "sessions" / "bad"
        bad.mkdir(parents=True)
        (bad / "session.json").write_text("{not json")
        assert [s["id"] for s in sess.list_all()] == ["good"]

    def test_latest_active_ignores_finished(self):
        sess.create("20250101-000000", None, ["a"])
        sess.create("20250102-000000", None, ["a"])
        sess.complete("20250102-000000")
        assert sess.latest_active()["id"] == "20250101-000000"

    def test_latest_active_none_when_empty(self):
        assert sess.latest_active() is None


class TestMigration:
    def test_v1_session_gains_v2_fields(self, ckad_home):
        d = ckad_home / "sessions" / "old"
        d.mkdir(parents=True)
        (d / "session.json").write_text(json.dumps({
            "id": "old", "domain": None, "created": "2025-01-01T00:00:00", "status": "active",
            "exercises": [{"id": "a", "result": None, "elapsed": 0}], "current": 0, "trace": [],
        }))
        s = sess.load("old")
        assert s["version"] == sess.SCHEMA_VERSION
        assert s["exercises"][0]["namespace"].startswith("ckad-")
        assert s["exercises"][0]["attempts"] == 0

    def test_migration_preserves_results(self, ckad_home):
        d = ckad_home / "sessions" / "old"
        d.mkdir(parents=True)
        (d / "session.json").write_text(json.dumps({
            "id": "old", "status": "completed", "created": "x", "current": 1, "domain": None,
            "exercises": [{"id": "a", "result": "passed", "elapsed": 12}],
        }))
        assert sess.load("old")["exercises"][0]["result"] == "passed"


class TestRecording:
    def test_record_marks_result_and_advances(self):
        sess.create("s1", None, ["a", "b"])
        s = sess.record("s1", "a", True, 12.3)
        assert s["exercises"][0]["result"] == "passed"
        assert s["current"] == 1

    def test_record_accumulates_elapsed_across_attempts(self):
        sess.create("s1", None, ["a"])
        sess.note_attempt("s1", "a", 5.0, [])
        s = sess.record("s1", "a", True, 7.0)
        assert s["exercises"][0]["elapsed"] == 12.0

    def test_note_attempt_does_not_consume_the_exercise(self):
        sess.create("s1", None, ["a", "b"])
        s = sess.note_attempt("s1", "a", 3.0, [{"status": "fail"}])
        assert s["exercises"][0]["result"] is None
        assert s["exercises"][0]["attempts"] == 1
        assert s["current"] == 0

    def test_record_counts_attempts(self):
        sess.create("s1", None, ["a"])
        sess.note_attempt("s1", "a", 1.0, [])
        s = sess.record("s1", "a", False, 1.0)
        assert s["exercises"][0]["attempts"] == 2

    def test_hints_and_solution_are_tracked(self):
        sess.create("s1", None, ["a"])
        sess.note_hint("s1", "a")
        sess.note_hint("s1", "a")
        s = sess.note_solution("s1", "a")
        assert s["exercises"][0]["hints_used"] == 2
        assert s["exercises"][0]["solution_shown"] is True

    def test_solution_flag_survives_record(self):
        sess.create("s1", None, ["a"])
        sess.note_solution("s1", "a")
        s = sess.record("s1", "a", True, 1.0, solution_shown=False)
        assert s["exercises"][0]["solution_shown"] is True

    def test_unknown_exercise_id_is_ignored(self):
        sess.create("s1", None, ["a"])
        sess.record("s1", "does-not-exist", True, 1.0)
        assert sess.load("s1")["exercises"][0]["result"] is None

    def test_trace_is_timestamped(self):
        sess.create("s1", None, ["a"])
        sess.append_trace("s1", {"event": "submit"})
        entry = sess.load("s1")["trace"][0]
        assert entry["event"] == "submit" and "t" in entry

    def test_advance_skips_already_answered(self):
        sess.create("s1", None, ["a", "b", "c"])
        sess.record("s1", "b", True, 1.0)
        assert sess.load("s1")["current"] == 0
        sess.record("s1", "a", True, 1.0)
        assert sess.load("s1")["current"] == 2


class TestScoring:
    def test_score_of_mixed_session(self):
        sess.create("s1", None, ["a", "b", "c"])
        sess.record("s1", "a", True, 10.0)
        sess.record("s1", "b", False, 20.0)
        sc = sess.score(sess.load("s1"))
        assert (sc["passed"], sc["failed"], sc["pending"]) == (1, 1, 1)
        assert sc["elapsed"] == 30.0
        assert sc["pass_rate"] == pytest.approx(1 / 3, abs=0.001)

    def test_progress(self):
        sess.create("s1", None, ["a", "b"])
        sess.record("s1", "a", True, 1.0)
        assert sess.progress(sess.load("s1")) == (1, 2)

    def test_empty_session_has_zero_pass_rate(self):
        sess.create("s1", None, [])
        assert sess.score(sess.load("s1"))["pass_rate"] == 0.0


class TestTeardown:
    def test_kill_deletes_labelled_and_declared_namespaces(self, monkeypatch):
        sess.create("s1", None, ["a", "b"], context="kind-ckad-prep")
        deleted = []
        monkeypatch.setattr(cluster, "session_namespaces",
                            lambda ctx, sid: ["ckad-s1-stray"])
        monkeypatch.setattr(cluster, "delete_namespaces",
                            lambda ctx, names, wait=False: deleted.extend(names))
        names = sess.kill("s1")
        assert "ckad-s1-stray" in names
        assert sess.namespace_for("s1", "a") in names
        assert sorted(deleted) == sorted(names)
        assert sess.load("s1")["status"] == "killed"

    def test_delete_removes_session_dir(self, monkeypatch, ckad_home):
        sess.create("s1", None, ["a"], context="kind-ckad-prep")
        monkeypatch.setattr(cluster, "session_namespaces", lambda ctx, sid: [])
        monkeypatch.setattr(cluster, "delete_namespaces", lambda ctx, names, wait=False: None)
        sess.delete("s1")
        assert not (ckad_home / "sessions" / "s1").exists()

    def test_delete_survives_cluster_errors(self, monkeypatch, ckad_home):
        sess.create("s1", None, ["a"], context="kind-ckad-prep")

        def boom(ctx, sid):
            raise cluster.ClusterError("cluster gone")

        monkeypatch.setattr(cluster, "session_namespaces", boom)
        sess.delete("s1")
        assert not (ckad_home / "sessions" / "s1").exists()


class TestOrdering:
    def test_newest_first_by_creation_not_by_name(self, ckad_home):
        # prefixed ids ('agent-', 'validate-') break a plain name sort
        old = sess.create("agent-20250101-000000", None, ["a"])
        new = sess.create("20250102-000000", None, ["a"])
        old["created"], new["created"] = "2025-01-01T00:00:00", "2025-01-02T00:00:00"
        sess.save(old)
        sess.save(new)
        assert [s["id"] for s in sess.list_all()][0] == "20250102-000000"

    def test_latest_active_is_the_most_recent(self, ckad_home):
        stale = sess.create("zz-old-test-session", None, ["a"])
        stale["created"] = "2020-01-01T00:00:00"
        sess.save(stale)
        fresh = sess.create("agent-20250102-000000", None, ["a"])
        fresh["created"] = "2025-01-02T00:00:00"
        sess.save(fresh)
        assert sess.latest_active()["id"] == "agent-20250102-000000"


class TestCurrentSessionPointer:
    def test_start_then_resolve_returns_the_same_session(self, ckad_home):
        sess.create("agent-1", None, ["a"])
        sess.set_current("agent-1")
        assert sess.resolve(None)["id"] == "agent-1"

    def test_pointer_survives_completion(self, ckad_home):
        # the whole point: `report` must still mean the session just finished
        sess.create("zz-unrelated", None, ["a"])       # another active session
        sess.create("agent-1", None, ["a"])
        sess.set_current("agent-1")
        sess.complete("agent-1")
        assert sess.resolve(None)["id"] == "agent-1"

    def test_explicit_id_wins(self, ckad_home):
        sess.create("agent-1", None, ["a"])
        sess.create("agent-2", None, ["a"])
        sess.set_current("agent-1")
        assert sess.resolve("agent-2")["id"] == "agent-2"

    def test_falls_back_to_latest_active(self, ckad_home):
        sess.create("agent-1", None, ["a"])
        assert sess.resolve(None)["id"] == "agent-1"

    def test_stale_pointer_is_ignored(self, ckad_home):
        sess.create("agent-1", None, ["a"])
        sess.set_current("deleted-session")
        assert sess.resolve(None)["id"] == "agent-1"

    def test_deleting_the_current_session_clears_the_pointer(self, ckad_home, monkeypatch):
        sess.create("agent-1", None, ["a"], context="kind-x")
        sess.set_current("agent-1")
        monkeypatch.setattr(cluster, "session_namespaces", lambda ctx, sid: [])
        monkeypatch.setattr(cluster, "delete_namespaces", lambda ctx, names, wait=False: None)
        sess.delete("agent-1")
        assert sess.get_current() is None

    def test_no_sessions_at_all_raises(self, ckad_home):
        with pytest.raises(FileNotFoundError, match="no active session"):
            sess.resolve(None)


class TestSetupMarker:
    def test_setup_is_recorded_per_exercise(self):
        sess.create("s-setup", None, ["a", "b"])
        assert not sess.setup_done(sess.load("s-setup"), "a")
        sess.note_setup("s-setup", "a")
        s = sess.load("s-setup")
        assert sess.setup_done(s, "a") and not sess.setup_done(s, "b")


class TestStale:
    def test_only_idle_active_sessions(self):
        for sid, status in (("old-active", "active"), ("old-done", "completed"), ("new-active", "active")):
            sess.create(sid, None, ["a"])
            s = sess.load(sid)
            s["status"] = status
            sess.save(s)
        for sid in ("old-active", "old-done"):
            path = sess.sessions_dir() / sid / "session.json"
            data = json.loads(path.read_text())
            data["updated"] = "2020-01-01T00:00:00"
            path.write_text(json.dumps(data))
        assert [s["id"] for s in sess.stale(2)] == ["old-active"]

